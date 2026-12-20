"""Task-scoped, dark SLM preview default after a published manual SIM9 run."""

from __future__ import annotations

import copy
import logging
import time
from dataclasses import dataclass
from typing import Any

from PyQt5 import sip
from PyQt5.QtCore import QTimer

from sim_control.models import DaqLineConfig
from sim_control.slm_repertoire import SlmRepertoireProfile

logger = logging.getLogger(__name__)


@dataclass
class _Request:
    capture_id: str
    publication_id: str
    controller: Any
    profile: SlmRepertoireProfile
    wavelength: int
    mode: str
    flm_daq: DaqLineConfig | None = None
    flm_low_confirmed: bool = False
    ready: bool = False
    saved: bool = False
    scheduled: bool = False


def _mode(cfg):
    system = getattr(cfg, "system", None)
    aotf = getattr(cfg, "aotf", None)
    if system == "microfluidics" and aotf is not None:
        return "aotf"
    if system == "flm" and aotf is None:
        return "flm"
    return None


def cancel(window, *, flm_only=False):
    req = window.__dict__.get("_post_sim9_pattern")
    if req is not None and (not flm_only or req.mode == "flm"):
        window.__dict__.pop("_post_sim9_pattern", None)


def arm(window, capture_id, publication_id, wavelength, profile):
    """Keep only the most recent eligible manual GUI task and its DAQ mapping."""
    cancel(window)
    cfg = window.sim_app_config
    mode = _mode(cfg)
    if not (mode and capture_id and publication_id and isinstance(profile, SlmRepertoireProfile)):
        return
    controller = window.sim_acquisition_controller
    flm_daq = None
    if mode == "flm":
        if controller.daq_config != cfg.daq:
            return
        flm_daq = copy.copy(controller.daq_config)
    window._post_sim9_pattern = _Request(
        str(capture_id), str(publication_id), controller, profile, int(wavelength), mode, flm_daq,
    )


def observe_flm_daq_cleanup(window, task_id, device_name, low_confirmed):
    """Accept only the current FLM acquisition's own final all-low write result."""
    req = window.__dict__.get("_post_sim9_pattern")
    if req is None or req.flm_daq is None or str(task_id) != req.capture_id:
        return
    if low_confirmed is True and req.flm_daq.device_name == device_name:
        req.flm_low_confirmed = True
        _schedule_if_ready(window, req)
    else:
        cancel(window)
        logger.warning("SIM-FLM SIM9 3dir skipped: final NI all-low write not confirmed for %s", task_id)


def event(window, task_id, outcome):
    """Capture completion and TIFF publication can arrive in either order."""
    req = window.__dict__.get("_post_sim9_pattern")
    if req is None:
        return
    key = str(task_id)
    if outcome == "failed" and key in (req.capture_id, req.publication_id):
        cancel(window)
        return
    if key == req.capture_id and outcome in ("ready", "stack_published"):
        req.ready = True
    if key == req.publication_id and outcome in ("saved", "stack_published"):
        req.saved = True
    _schedule_if_ready(window, req)


def _schedule_if_ready(window, req):
    if req.ready and req.saved and not req.scheduled and (req.flm_daq is None or req.flm_low_confirmed):
        req.scheduled = True
        # Release the acquisition/batch and allow the existing preview-resume path
        # to run first. Never change a running waveform or delay the save callback.
        deadline = time.monotonic() + 5
        QTimer.singleShot(0, lambda: _apply_if_idle(window, req, deadline))


def _apply_if_idle(window, req, deadline):
    if sip.isdeleted(window) or window.__dict__.get("_post_sim9_pattern") is not req:
        return
    control = req.controller
    cfg = window.sim_app_config
    combo = window.ui.cmb_SLM_immediateRO
    if (window.sim_acquisition_controller is not control or window.sim_current_task_id != req.capture_id
            or not window.sim_slm_connected or not window.sim_camera_connected
            or control.repertoire_profile is not req.profile
            or _mode(cfg) != req.mode or cfg.selected_laser_nm != req.wavelength
            or (req.flm_daq is not None and not (req.flm_daq == cfg.daq == control.daq_config))
            or combo.currentData() is not None or control.is_immediate_live_engaged
            or getattr(window, "_sim_stage_position_closing", False)):
        cancel(window)
        return
    # The queued terminal summary may precede controller lease release; restoring
    # live preview can also briefly own the camera-config worker. Never wait for
    # an unrelated hardware operation or replay a request after new user intent.
    if control.is_busy or getattr(window, "_sim_camera_apply_thread", None) is not None:
        if time.monotonic() < deadline:
            QTimer.singleShot(25, lambda: _apply_if_idle(window, req, deadline))
        else:
            cancel(window)
            logger.warning("SIM9 3dir skipped: camera/controller still busy")
        return
    cancel(window)
    if (window._sim_runtime_busy() or not window._aotf_output_ready(control)
            or getattr(window, "_aotf_queued_power_seq", None) is not None):
        return
    # Cached candidates already passed the controller's preview wavelength
    # compatibility, board radius, naming and ACT_IMMEDIATE checks. Red boards
    # can use the historical 647 alias; prefer an exact wavelength if present.
    candidates = [item for item in control.list_immediate_running_orders(req.wavelength)
                  if item.get("selectable") and item.get("preview_slot") == "3dir"]
    exact = [item for item in candidates if item.get("parsed_wavelength_nm") == req.wavelength]
    matches = exact or candidates
    if len(matches) == 1:
        item = matches[0]
        idx = int(item["index"])
        row = combo.findData(idx)
        if row >= 0 and combo.itemText(row) == item["name"]:
            if req.flm_daq is None:
                window._activate_immediate_now(idx, req.wavelength, dark_default=True)
            else:
                window._activate_immediate_now(
                    idx, req.wavelength, dark_default=True, dark_flm=(req.profile, req.flm_daq),
                )
            return
    window._sim_pattern_error = "SIM9 已保存，未找到唯一匹配的 3dir 图案；请核对 SLM 图案列表。"
    logger.warning("%s (%s nm, %s mm)", window._sim_pattern_error, req.wavelength, req.profile.mask_radius_mm)
    window.update_sim_slm_controls()
