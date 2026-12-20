"""Package already-qualified SIM9 measurement evidence. No instrument access."""
from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

CERT_PATH = (Path(__file__).resolve().parents[1] / "systems" / "microfluidics"
             / "config" / "sim9_wrap_qualification.local.json")
ATTESTATION = "verified_loaded_f180_program_matches_captured_trace"
LIMIT = 256 * 1024 * 1024
HEX = re.compile(r"[0-9a-f]{64}")
HASH_KEYS = ("profile_sha256", "daq_sha256", "archive_sha256")
TIMING_KEYS = ("exposure_us", "sample_rate_hz", "edge_pulse_us", "slm_enable_guard_us")
SCOPE_KEYS = ("schema_version", *HASH_KEYS, *TIMING_KEYS, "ro_index", "ro_name",
              "trigger_polarity", "slm_identity")
CERT_ONLY = {"program_attestation", "observed_45_ordered_frames", "verified_wrap_phase1",
             "measured_max_us", "safety_margin_us", "artifact", "trace_sha256"}


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate context key: {key}")
        result[key] = value
    return result


def _load_context(path):
    with path.open("rb") as file:
        data = file.read(32 * 1024 + 1)
    if len(data) > 32 * 1024:
        raise ValueError("Context exceeds 32 KiB")
    ctx = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_pairs)
    if (not isinstance(ctx, dict) or ctx.get("evidence_kind") != "context_only"
            or CERT_ONLY.intersection(ctx)):
        raise ValueError("Supply a context-only export, not a certificate or measurement record")
    if type(ctx.get("schema_version")) is not int or ctx["schema_version"] != 1:
        raise ValueError("Unsupported context schema version")
    for key in HASH_KEYS:
        if not isinstance(ctx.get(key), str) or not HEX.fullmatch(ctx[key]):
            raise ValueError(f"Missing or invalid {key}")
    for key in (*TIMING_KEYS, "ro_index"):
        if type(ctx.get(key)) is not int or ctx[key] < (0 if key == "ro_index" else 1):
            raise ValueError(f"Missing or invalid {key}")
    if not isinstance(ctx.get("ro_name"), str) or not ctx["ro_name"].strip():
        raise ValueError("Missing RO name")
    if ctx.get("trigger_polarity") != {"slm_trigger": "active_high", "slm_finish": "active_high"}:
        raise ValueError("Unsupported trigger polarity")
    identity = ctx.get("slm_identity")
    names = ("microcode_version", "microcode_timestamp")
    if (not isinstance(identity, dict) or set(identity) != {"serial_number", *names}
            or type(identity["serial_number"]) is not int or identity["serial_number"] <= 0
            or any(not isinstance(identity[k], str) or not identity[k].strip() for k in names)):
        raise ValueError("Missing or invalid SLM identity")
    return {key: ctx[key] for key in SCOPE_KEYS}


def _measurement(measured_text, margin_text):
    try:
        measured, margin = Decimal(measured_text), Decimal(margin_text)
        if (not measured.is_finite() or not margin.is_finite() or measured <= 0
                or margin < 100 or measured + margin > 1_000_000 or float(measured) <= 0):
            raise ValueError("Require a positive measured maximum, >=100 us margin, and <=1000000 us total")
        return float(measured), float(margin)
    except InvalidOperation as exc:
        raise ValueError("Measurement and margin must be numbers in microseconds") from exc


def _hash_trace(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Trace must be an original, local, non-link evidence file")
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as f:
        prefix = f.read(8192)
        if b'OFFLINE_REFERENCE_NOT_MEASURED_NOT_CERTIFIED' in prefix or b'"evidence_kind": "context_only"' in prefix:
            raise ValueError('An offline reference or context export is not a measured trace')
        f.seek(0)
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            size += len(chunk)
            if size > LIMIT:
                raise ValueError("Trace exceeds 256 MiB")
            digest.update(chunk)
    if not size:
        raise ValueError("Trace is empty")
    return digest.hexdigest()


def _install(cert_path, source_trace, data):
    """Publish no-clobber; certificate appears only once its verified trace exists."""
    trace_path = cert_path.with_name(data["artifact"])
    if os.path.lexists(cert_path) or os.path.lexists(trace_path):
        raise FileExistsError("Certificate or trace already exists; archive prior evidence first")
    with tempfile.TemporaryDirectory(dir=cert_path.parent, prefix=".sim9-wrap-") as folder:
        private_trace = Path(folder) / "trace"
        private_cert = Path(folder) / "certificate"
        shutil.copyfile(source_trace, private_trace)
        if _hash_trace(private_trace) != data["trace_sha256"]:
            raise ValueError("Source trace changed after validation")
        private_cert.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.link(private_trace, trace_path)
        try:
            os.link(private_cert, cert_path)
        except BaseException:
            if os.path.samefile(private_trace, trace_path):
                trace_path.unlink()
            raise


def main(argv=None, *, cert_path=CERT_PATH):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True, type=Path)
    parser.add_argument("--trace", required=True, type=Path)
    parser.add_argument("--measured-max-us", required=True)
    parser.add_argument("--margin-us", required=True)
    parser.add_argument("--attest-loaded-program", action="store_true", help="Trace is from the attested loaded F180 program and exact conditions.")
    parser.add_argument("--attest-45-ordered", action="store_true", help="Witness directly confirms all 45 frames in order.")
    parser.add_argument("--attest-wrap-phase1", action="store_true", help="Witness directly confirms phase 1 at every wrap.")
    parser.add_argument("--write", action="store_true", help="Install the verified trace and certificate; otherwise print summary only.")
    args = parser.parse_args(argv)
    try:
        if not (args.attest_loaded_program and args.attest_45_ordered and args.attest_wrap_phase1):
            raise ValueError("Three explicit attestations are required. Do not attest without matching witnessed evidence.")
        if args.context.resolve() == args.trace.resolve():
            raise ValueError("Context export cannot serve as trace evidence")
        data = _load_context(args.context)
        measured, margin = _measurement(args.measured_max_us, args.margin_us)
        suffix = args.trace.suffix.lower()
        if not re.fullmatch(r"\.[a-z0-9]{1,12}", suffix):
            suffix = ".bin"
        data.update(program_attestation=ATTESTATION, observed_45_ordered_frames=True,
                    verified_wrap_phase1=True, measured_max_us=measured, safety_margin_us=margin,
                    artifact="sim9_wrap_trace.local" + suffix, trace_sha256=_hash_trace(args.trace))
        if args.write:
            _install(cert_path, args.trace, data)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(f"{'Installed' if args.write else 'Dry run (nothing written)'}: {cert_path}")
    print(f"RO {data['ro_index']} ({data['ro_name']}), measured max {measured:g} us + margin {margin:g} us")
    print(f"Trace SHA-256: {data['trace_sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
