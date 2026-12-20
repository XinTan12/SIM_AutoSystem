"""Validate the local, instrument-qualified R11 wrap timing before real SIM9.

The certificate is an operator attestation tied to independently recorded trace
bytes. It is not a driver timing readback. The SDK has no readback of the full
loaded repertoire bytes: the indexed RO list is fingerprinted, and the operator
must requalify after any reprogramming, even when names are unchanged.
"""

from dataclasses import asdict
from decimal import Decimal, ROUND_CEILING
import hashlib
import json
import math
from pathlib import Path
import re
from zipfile import BadZipFile, ZipFile

from .errors import HardwareError
from .slm_lit_pair_source import _read_archive_member, _read_orders


SLM_WRAP_CERTIFICATE = (
    Path(__file__).resolve().parents[1]
    / "systems" / "microfluidics" / "config" / "sim9_wrap_qualification.local.json"
)
SLM_WRAP_F180_DIR = Path(__file__).resolve().parents[1] / "patterns" / "patterns_mf_f180"
# In this waveform implementation both timed SLM command lines are active-high.
WRAP_TRIGGER_POLARITY = {"slm_trigger": "active_high", "slm_finish": "active_high"}
WRAP_PROGRAM_ATTESTATION = "verified_loaded_f180_program_matches_captured_trace"
EXPERIMENTAL_WRAP_MIN_US = 1_000
_MIN_MARGIN_US = 100
_MAX_GUARD_US = 1_000_000
_MAX_CERT_BYTES = 32 * 1024
_MAX_TRACE_BYTES = 256 * 1024 * 1024
_HEX = re.compile(r"[0-9a-f]{64}")
_LOCAL_TRACE_NAME = re.compile(r"[A-Za-z0-9_.-]{1,120}")


def _not_qualified(reason):
    return HardwareError(f"SLM 九帧循环边界未经实机验证：{reason}")


def require_slm_wrap_certificate():
    """Early no-hardware file check for the real continuous entry."""
    path = SLM_WRAP_CERTIFICATE
    try:
        if path.is_symlink() or not path.is_file():
            raise _not_qualified(f"缺少本机 wrap 测量证明 {path.name}。")
    except OSError as exc:
        raise _not_qualified(f"无法检查本机 wrap 测量证明：{exc}") from exc
    return path


def _stable_sha(value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def slm_wrap_profile_sha256(profile):
    """Hash the exact board-reported repertoire name, radius and indexed RO list."""
    return _stable_sha({
        "repertoire_name": profile.repertoire_name,
        "running_orders": list(profile.running_orders),
        "mask_radius_mm": profile.mask_radius_mm,
    })


def slm_wrap_daq_sha256(daq_config):
    """Hash all active port mappings, including the exact NI device name."""
    return _stable_sha(asdict(daq_config))


def _reject_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate certificate key: {key}")
        result[key] = value
    return result


def _file_sha(path, max_size):
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            size += len(chunk)
            if size > max_size:
                raise ValueError(f"{path.name}: exceeds size bound")
            digest.update(chunk)
    if size == 0:
        raise ValueError(f"{path.name}: empty artifact")
    return digest.hexdigest()


def _f180_archive_sha256(profile):
    stem = re.sub(r"\.(?:repz11|rep)$", "", profile.repertoire_name, flags=re.IGNORECASE)
    if not re.fullmatch(r"2d_[0-9]+(?:\.[0-9]+)?", stem, flags=re.ASCII):
        raise ValueError("Unsupported F180 repertoire name")
    archive = SLM_WRAP_F180_DIR / f"{stem}.repz11"
    if archive.is_symlink() or archive.resolve().parent != SLM_WRAP_F180_DIR.resolve():
        raise ValueError("F180 repertoire archive must be the local non-link file")
    # Read and hash the same bytes rather than validating and hashing two
    # separate versions of a file that could have changed between reads.
    with archive.open("rb") as file:
        payload = file.read(8 * 1024 * 1024 + 1)
    if len(payload) > 8 * 1024 * 1024:
        raise ValueError("F180 repertoire archive exceeds size bound")
    from io import BytesIO
    with ZipFile(BytesIO(payload)) as bundle:
        rep = _read_archive_member(bundle, f"{stem}.rep")
        parsed = _read_orders(rep.decode("utf-8-sig").replace("\r\n", "\n"))
    if parsed is None or parsed[1] != profile.running_orders:
        raise ValueError("Local F180 archive indexed Running Orders differ from the connected profile")
    return hashlib.sha256(payload).hexdigest()


def _number(value, *, lower):
    if type(value) not in (int, float) or not math.isfinite(value) or value < lower:
        raise ValueError(f"Expected a finite number >= {lower} µs")
    return Decimal(str(value))


def load_slm_wrap_qualification(
    slm, daq_config, profile, ro_index, ro_name, exposure_us, *,
    sample_rate_hz, edge_pulse_us, slm_enable_guard_us,
):
    """Match exact capture conditions and only then read the connected-board identity."""
    path = require_slm_wrap_certificate()
    try:
        with path.open("rb") as file:
            data = file.read(_MAX_CERT_BYTES + 1)
        if len(data) > _MAX_CERT_BYTES:
            raise ValueError("Certificate exceeds size bound")
        cert = json.loads(data.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
        if not isinstance(cert, dict):
            raise ValueError("Certificate must be a JSON object")
        if type(ro_index) is not int or (ro_index, ro_name) not in profile.running_orders:
            raise ValueError("Selected RO is not present at its indexed profile identity")
        expected = {
            "schema_version": 1,
            "program_attestation": WRAP_PROGRAM_ATTESTATION,
            "profile_sha256": slm_wrap_profile_sha256(profile),
            "daq_sha256": slm_wrap_daq_sha256(daq_config),
            "trigger_polarity": WRAP_TRIGGER_POLARITY,
            "ro_index": ro_index,
            "ro_name": ro_name,
            "exposure_us": exposure_us,
            "sample_rate_hz": sample_rate_hz,
            "edge_pulse_us": edge_pulse_us,
            "slm_enable_guard_us": slm_enable_guard_us,
            "observed_45_ordered_frames": True,
            "verified_wrap_phase1": True,
        }
        for key, value in expected.items():
            candidate = cert.get(key)
            if type(candidate) is not type(value) or candidate != value:
                raise ValueError(f"Certificate does not match {key}")
        for key in ("exposure_us", "sample_rate_hz", "edge_pulse_us", "slm_enable_guard_us"):
            if type(expected[key]) is not int or expected[key] <= 0:
                raise ValueError(f"Invalid current {key}")
        archive_sha = cert.get("archive_sha256")
        if not isinstance(archive_sha, str) or not _HEX.fullmatch(archive_sha):
            raise ValueError("Invalid F180 archive SHA-256")
        if _f180_archive_sha256(profile) != archive_sha:
            raise ValueError("F180 repertoire archive SHA-256 mismatch")
        trace_id, trace_hash = cert.get("artifact"), cert.get("trace_sha256")
        if (not isinstance(trace_id, str) or not _LOCAL_TRACE_NAME.fullmatch(trace_id)
                or trace_id in (".", "..", path.name)):
            raise ValueError("Artifact must be a sibling file name (not a path)")
        if not isinstance(trace_hash, str) or not _HEX.fullmatch(trace_hash):
            raise ValueError("Invalid artifact SHA-256")
        trace_path = path.with_name(trace_id)
        if trace_path.is_symlink() or trace_path.resolve().parent != path.resolve().parent:
            raise ValueError("Artifact must be a local non-link file")
        if _file_sha(trace_path, _MAX_TRACE_BYTES) != trace_hash:
            raise ValueError("Measurement artifact SHA-256 mismatch")
        measured = _number(cert.get("measured_max_us"), lower=0)
        if measured <= 0:
            raise ValueError("Measured maximum must be positive")
        margin = _number(cert.get("safety_margin_us"), lower=_MIN_MARGIN_US)
        if measured + margin > _MAX_GUARD_US:
            raise ValueError("Measured time plus margin exceeds supported wrap guard")
        identity = cert.get("slm_identity")
        if (not isinstance(identity, dict) or set(identity) != {
            "serial_number", "microcode_version", "microcode_timestamp",
        } or type(identity["serial_number"]) is not int or identity["serial_number"] <= 0
                or any(not isinstance(identity[k], str) or not identity[k].strip()
                       for k in ("microcode_version", "microcode_timestamp"))):
            raise ValueError("Invalid certificate board serial/microcode identity")
        if slm.read_wrap_hardware_identity() != identity:
            raise ValueError("Connected board serial or microcode differs from measured hardware")
    except (AttributeError, BadZipFile, HardwareError, OSError, OverflowError, RuntimeError, TypeError, ValueError) as exc:
        raise _not_qualified(str(exc)) from exc
    return {
        "guard_us": int((measured + margin).to_integral_value(rounding=ROUND_CEILING)),
        "measured_max_us": float(measured),
        "safety_margin_us": float(margin),
        "trace_sha256": trace_hash,
        "artifact": trace_id,
        "archive_sha256": archive_sha,
        **expected,
        "slm_identity": identity,
        "evidence_kind": "local_operator_attested_measurement",
        "source": "local_operator_attested_measurement",
    }

def resolve_physical_slm_wrap(
    slm, daq_config, profile, ro_index, ro_name, exposure_us, *,
    sample_rate_hz, edge_pulse_us, slm_enable_guard_us,
):
    """Use complete local measured evidence if supplied; otherwise label the trial explicitly."""
    try:
        SLM_WRAP_CERTIFICATE.lstat()
    except FileNotFoundError:
        # Missing evidence is deliberately distinct from mismatched/corrupt evidence.
        # The user's experimental run still binds the actual board and local F180 program.
        archive_sha = _f180_archive_sha256(profile)
        if type(ro_index) is not int or (ro_index, ro_name) not in profile.running_orders:
            raise HardwareError("Experimental SIM9 requires the exact identified F180 Running Order.")
        identity = slm.read_wrap_hardware_identity()
        if (not isinstance(identity, dict) or type(identity.get("serial_number")) is not int
                or identity["serial_number"] <= 0
                or any(not isinstance(identity.get(key), str) or not identity[key].strip()
                       for key in ("microcode_version", "microcode_timestamp"))):
            raise HardwareError("R11 board identity could not be verified for continuous SIM9.")
        return {
            "guard_us": EXPERIMENTAL_WRAP_MIN_US,
            "engineering_minimum_us": EXPERIMENTAL_WRAP_MIN_US,
            "source": "unverified_wrap",
            "evidence_kind": "operator_requested_experimental",
            "optical_phase_verified": False,
            "archive_sha256": archive_sha,
            "profile_sha256": slm_wrap_profile_sha256(profile),
            "slm_identity": identity,
            "ro_index": ro_index,
            "ro_name": ro_name,
            "exposure_us": exposure_us,
            "sample_rate_hz": sample_rate_hz,
            "edge_pulse_us": edge_pulse_us,
            "slm_enable_guard_us": slm_enable_guard_us,
        }
    result = load_slm_wrap_qualification(
        slm, daq_config, profile, ro_index, ro_name, exposure_us,
        sample_rate_hz=sample_rate_hz, edge_pulse_us=edge_pulse_us,
        slm_enable_guard_us=slm_enable_guard_us,
    )
    return {
        **result, "optical_phase_verified": True,
        "qualified_guard_us": result["guard_us"],
        "engineering_minimum_us": EXPERIMENTAL_WRAP_MIN_US,
        "guard_us": max(EXPERIMENTAL_WRAP_MIN_US, result["guard_us"]),
    }
