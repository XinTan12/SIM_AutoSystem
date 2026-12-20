import hashlib
import json

import pytest

from tools.sim9_wrap_qualify import main


@pytest.fixture
def evidence(tmp_path):
    context, trace = tmp_path / "context.json", tmp_path / "scope.csv"
    context.write_text(json.dumps({
        "evidence_kind": "context_only", "schema_version": 1,
        "profile_sha256": "a" * 64, "daq_sha256": "b" * 64, "archive_sha256": "c" * 64,
        "ro_index": 2, "ro_name": "561_1.1_2d_10ms", "exposure_us": 10000,
        "sample_rate_hz": 1000000, "edge_pulse_us": 10, "slm_enable_guard_us": 500,
        "trigger_polarity": {"slm_trigger": "active_high", "slm_finish": "active_high"},
        "slm_identity": {"serial_number": 7, "microcode_version": "a", "microcode_timestamp": "b"},
    }), encoding="utf-8")
    trace.write_bytes(b"fixture-only trace bytes")
    args = ["--context", str(context), "--trace", str(trace),
            "--measured-max-us", "7.5", "--margin-us", "100",
            "--attest-loaded-program", "--attest-45-ordered", "--attest-wrap-phase1"]
    return args, trace, tmp_path / "sim9_wrap_qualification.local.json"


def test_dry_run_then_install_and_refuse_replacement(evidence):
    args, original, cert = evidence
    assert main(args, cert_path=cert) == 0
    assert not cert.exists()
    assert not list(cert.parent.glob("sim9_wrap_trace.local.*"))
    assert main([*args, "--write"], cert_path=cert) == 0
    initial = cert.read_bytes()
    value = json.loads(initial)
    installed = cert.with_name(value["artifact"])
    assert value["trace_sha256"] == hashlib.sha256(original.read_bytes()).hexdigest()
    assert value["measured_max_us"] == 7.5 and value["verified_wrap_phase1"] is True
    assert "evidence_kind" not in value
    assert installed.read_bytes() == original.read_bytes()
    original.write_bytes(b"changed trace")
    with pytest.raises(SystemExit):
        main([*args, "--write"], cert_path=cert)
    assert cert.read_bytes() == initial
    assert installed.read_bytes() != original.read_bytes()


@pytest.mark.parametrize("invalid", ["no-attestation", "missing-context", "bad-margin", "empty-trace", "near-zero"])
def test_rejects_without_install(evidence, invalid):
    args, trace, cert = evidence
    if invalid == "no-attestation":
        args.remove("--attest-wrap-phase1")
    elif invalid == "missing-context":
        cert.with_name("context.json").unlink()
    elif invalid == "bad-margin":
        args[args.index("--margin-us") + 1] = "99"
    elif invalid == "near-zero":
        args[args.index("--measured-max-us") + 1] = "1e-1000"
    else:
        trace.write_bytes(b"")
    with pytest.raises(SystemExit):
        main([*args, "--write"], cert_path=cert)
    assert not cert.exists()
    assert not list(cert.parent.glob("sim9_wrap_trace.local.*"))


def test_offline_reference_cannot_be_used_as_scope_trace(tmp_path):
    from tools.sim9_wrap_qualify import _hash_trace
    trace = tmp_path / "fake_scope.csv"
    trace.write_text("signal,status\nTRIGGER,OFFLINE_REFERENCE_NOT_MEASURED_NOT_CERTIFIED\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not a measured trace"):
        _hash_trace(trace)
