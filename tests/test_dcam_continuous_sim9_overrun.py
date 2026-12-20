from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sim_control.adapters import FusionBtCameraAdapter
from sim_control.errors import HardwareError
from sim_control.models import CameraConfig


@pytest.mark.parametrize("counts", [(19,), (0, 19)])
def test_continuous_sim9_rejects_native_overrun_before_reading_slots(counts):
    camera = Mock()
    camera.cap_transferinfo.side_effect = [SimpleNamespace(nFrameCount=count) for count in counts]
    camera.lasterr.return_value = SimpleNamespace(name="TIMEOUT")
    camera.wait_capevent_frameready.return_value = False
    adapter = FusionBtCameraAdapter()
    adapter._armed = True
    adapter._camera_config = CameraConfig(roi_width=2, roi_height=2)
    adapter._dcam_camera = camera

    with pytest.raises(HardwareError, match=r"DCAM.*19.*18"):
        adapter.read_frame_sequence(18, [], 561)
    camera.buf_getframe.assert_not_called()
