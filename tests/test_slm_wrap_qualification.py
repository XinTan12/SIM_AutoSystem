"""The real wrap route is fail-closed unless all measured identities agree."""

import ctypes
import hashlib
import json
from unittest.mock import Mock
from zipfile import ZipFile

import pytest

from sim_control.adapters import KopinSlmAdapter, _R11CommLib
from sim_control.errors import HardwareError
from sim_control.models import DaqLineConfig
from sim_control.slm_repertoire import SlmRepertoireProfile
from sim_control import slm_wrap_qualification as qualification


RO = "561_1.7_2d_50ms"
PROFILE = SlmRepertoireProfile("2d_1.7.repz11", ((0, "561_1.7_2d_10ms"), (1, RO)), 1.7, "name")
DAQ = DaqLineConfig()
HARDWARE = {
    "serial_number": 1234,
    "microcode_version": "1.4.108.77",
    "microcode_timestamp": "Tue Mar 10 12:34:56 2020",
}


@pytest.fixture
def rig(tmp_path, monkeypatch):
    cert_path = tmp_path / "sim9_wrap_qualification.local.json"
    monkeypatch.setattr(qualification, "SLM_WRAP_CERTIFICATE", cert_path)
    monkeypatch.setattr(qualification, "SLM_WRAP_F180_DIR", tmp_path)
    archive = tmp_path / "2d_1.7.repz11"
    with ZipFile(archive, "w") as file:
        file.writestr("2d_1.7.rep", 'prefix\nIMAGES_END\nDEFAULT "561_1.7_2d_10ms"\n[]\n"561_1.7_2d_50ms"\n[]\n')
    trace = tmp_path / "measurement.csv"
    trace.write_bytes(b"event,timestamp_us\nfinish,0\ntrigger_ack,801.125\n")
    payload = {
        "schema_version": 1,
        "program_attestation": qualification.WRAP_PROGRAM_ATTESTATION,
        "profile_sha256": qualification.slm_wrap_profile_sha256(PROFILE),
        "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "edge_pulse_us": 50,
        "slm_enable_guard_us": 1000,
        "observed_45_ordered_frames": True,
        "verified_wrap_phase1": True,
        "daq_sha256": qualification.slm_wrap_daq_sha256(DAQ),
        "trigger_polarity": qualification.WRAP_TRIGGER_POLARITY.copy(),
        "ro_index": 1,
        "ro_name": RO,
        "exposure_us": 1_000_000,
        "sample_rate_hz": 1_000_000,
        "artifact": trace.name,
        "trace_sha256": hashlib.sha256(trace.read_bytes()).hexdigest(),
        "measured_max_us": 801.125,
        "safety_margin_us": 110.25,
        "slm_identity": HARDWARE.copy(),
    }
    slm = Mock()
    slm.read_wrap_hardware_identity.return_value = HARDWARE.copy()

    def write():
        cert_path.write_text(json.dumps(payload), encoding="utf8")

    return cert_path, trace, payload, slm, write


def load(slm):
    return qualification.load_slm_wrap_qualification(
        slm, DAQ, PROFILE, 1, RO, 1_000_000, sample_rate_hz=1_000_000,
        edge_pulse_us=50, slm_enable_guard_us=1000,
    )


def test_missing_certificate_does_not_read_board(rig):
    _path, _trace, _payload, slm, _write = rig
    with pytest.raises(HardwareError, match=r"sim9_wrap_qualification\.local\.json"):
        load(slm)
    slm.read_wrap_hardware_identity.assert_not_called()


def test_valid_certificate_requires_matching_board_and_rounds_up(rig):
    _path, _trace, payload, slm, write = rig
    write()
    evidence = load(slm)
    slm.read_wrap_hardware_identity.assert_called_once_with()
    assert evidence["guard_us"] == 912
    assert evidence["trace_sha256"] == payload["trace_sha256"]
    assert evidence["evidence_kind"] == "local_operator_attested_measurement"


@pytest.mark.parametrize(("key", "value"), [
    ("schema_version", True), ("program_attestation", "guessed"),
    ("profile_sha256", "f" * 64), ("daq_sha256", "f" * 64),
    ("ro_index", 0), ("ro_name", "same radii not same RO"),
    ("trigger_polarity", {"slm_trigger": "active_low", "slm_finish": "active_high"}),
    ("exposure_us", 20_000), ("sample_rate_hz", 500_000),
    ("edge_pulse_us", 49), ("slm_enable_guard_us", 999), ("archive_sha256", "a" * 64),
    ("observed_45_ordered_frames", False), ("verified_wrap_phase1", False),
    ("artifact", "../measurement.csv"), ("trace_sha256", "a" * 64),
    ("measured_max_us", 0), ("measured_max_us", float("nan")),
    ("safety_margin_us", 99.999), ("safety_margin_us", 2_000_000),
])
def test_invalid_certificate_fails_before_board_read(rig, key, value):
    _path, _trace, payload, slm, write = rig
    payload[key] = value
    write()
    with pytest.raises(HardwareError, match="wrap|Certificate|SLM"):
        load(slm)
    slm.read_wrap_hardware_identity.assert_not_called()


def test_changed_artifact_bytes_fail_before_board_read(rig):
    _path, trace, _payload, slm, write = rig
    write()
    trace.write_bytes(b"changed")
    with pytest.raises(HardwareError, match="SHA-256 mismatch"):
        load(slm)
    slm.read_wrap_hardware_identity.assert_not_called()


def test_board_change_invalidates_certificate(rig):
    _path, _trace, _payload, slm, write = rig
    write()
    slm.read_wrap_hardware_identity.return_value = {**HARDWARE, "microcode_version": "99.0.0.0"}
    with pytest.raises(HardwareError, match="microcode differs"):
        load(slm)


def test_sdk_identity_marshals_four_words_and_timestamp_without_hardware():
    class FakeDLL:
        pass

    dll = FakeDLL()

    def get_version(array):
        array[:] = (77, 108, 4, 1)
        return _R11CommLib.FDD_SUCCESS

    def get_timestamp(buf, size):
        assert size == 64
        ctypes.memmove(buf, b"Tue Mar 10 12:34:56 2020\x00", 25)
        return _R11CommLib.FDD_SUCCESS

    dll.R11_RpcMicroGetCodeVersion = get_version
    dll.R11_RpcMicroGetCodeTimestamp = get_timestamp
    sdk = object.__new__(_R11CommLib)
    sdk.dll = dll
    sdk.get_serial_number = lambda: 1234
    slm = object.__new__(KopinSlmAdapter)
    slm._sdk = sdk
    slm._device_open = True
    assert slm.read_wrap_hardware_identity() == HARDWARE
